"""Local replay of verified contact recall and real cross-session receipt binding."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from astrbot.core import companion_hooks
from astrbot.core.agent.message import Message, TextPart
from astrbot.core.companion.contact_history import (
    contact_history,
    conversation_continuity,
    private_outbox,
    speech_evidence,
)
from astrbot.core.companion.diary import DiaryService
from astrbot.core.companion.evidence import (
    FRIEND_NOTICE_TEXT,
    IntentionGrant,
    PreparedCompanionInput,
    PreparedSource,
    memory_check_context,
)
from astrbot.core.companion.history import _refresh_contact_history
from astrbot.core.companion.memory_tools import CompanionMemoryTools
from astrbot.core.companion.retained_state import _recalled_keepsakes
from astrbot.core.db.po import (
    CompanionHead,
    CompanionRevision,
    SourceHead,
    SourceRevision,
)
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.astr_message_event import current_message_event
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform import Platform
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
    AiocqhttpAdapter,
)
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.source_manager import SourceManager
from astrbot.core.star.context import Context
from astrbot.core.tools.message_tools import SendMessageToUserTool

NOW = datetime(2026, 12, 13, 11, tzinfo=UTC)
OWNER = '["aiocqhttp","default","42","cat","FriendMessage","12345"]'
PEER = OWNER.replace("12345", "54321")
SCOPE = PEER.replace('"cat",', "")
TARGET = "default:FriendMessage:54321"


def _event(user="12345"):
    e = MagicMock(spec=AiocqhttpMessageEvent)
    e._execution_active = True
    e.trace = MagicMock()
    e.role = "admin"
    e.unified_msg_origin = "default:FriendMessage:" + user
    e.get_platform_id.return_value = "default"
    e.get_platform_name.return_value = "aiocqhttp"
    e.get_group_id.return_value = ""
    e.get_sender_id.return_value = user
    e.get_self_id.return_value = "42"
    e.get_message_type.return_value = MessageType.FRIEND_MESSAGE
    e.is_private_chat.return_value = True
    e.message_obj = SimpleNamespace(
        raw_message={
            "sub_type": "friend",
            "post_type": "message",
            "message_type": "private",
            "self_id": 42,
            "user_id": int(user),
        }
    )
    extras = {
        "_companion_prepared": PreparedCompanionInput(
            OWNER.replace("12345", user), "current", ()
        )
    }
    e.get_extra = extras.get
    e.set_extra = extras.__setitem__
    return e


@pytest_asyncio.fixture
async def chat(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "contacts.db"))
    await db.initialize()
    config = {
        "identity": {"owner_ids": ["12345"]},
        "memory": {"visibility": {"allow_self_timeline_everywhere": True}},
        "proactive": {"life_enabled": False},
    }
    ctx = SimpleNamespace(
        companion_configuration=config, get_config=lambda umo: {"timezone": "UTC"}
    )
    auth = SimpleNamespace(
        context=ctx,
        database=db,
        domain=lambda event: event.get_extra("_companion_prepared").domain,
    )
    auth.journal = DiaryService(auth)
    ctx.companion = auth
    try:
        yield ctx, _event(), db
    finally:
        await db.engine.dispose()


async def _exchange(db, *, peer="54321", persona="cat", name="小星の星光", notice=True):
    domain = PEER.replace("54321", peer).replace("cat", persona)
    scope = SCOPE.replace("54321", peer)
    async with db.get_db() as s:
        for i in range(2):
            mid = str(i + 1)
            at = NOW.timestamp() - 120 + i * 60
            ref = {"message_id": mid, "revision": "v"}
            for key, payload in [
                (
                    mid,
                    {
                        "sender_id": peer,
                        "sender_name": name if i else "",
                        "source_kind": "platform_message",
                        "occurred_at": at,
                        "text": FRIEND_NOTICE_TEXT + "～"
                        if notice and not i
                        else "private inbound",
                    },
                ),
                (
                    "r" + mid,
                    {
                        "sender_id": "42",
                        "source_kind": "protocol_accepted",
                        "occurred_at": at + 2,
                        "origin_source": ref,
                        "text": "private reply",
                    },
                ),
            ]:
                attrs = {"scope": scope, "source_id": key, "revision": "v"}
                s.add(SourceHead(**attrs))
                s.add(SourceRevision(**attrs, content=json.dumps(payload)))
            attrs = {
                "domain": domain,
                "kind": "reflection",
                "entry_id": mid,
                "revision": 1,
            }
            s.add(CompanionHead(**attrs))
            s.add(
                CompanionRevision(
                    **attrs,
                    created_at=at + 2,
                    source_refs=json.dumps([ref]),
                    payload='{"text":"private thought"}',
                )
            )
        await s.commit()


def test_voice_delivery_keeps_speech_content_separate_from_style():
    from astrbot.core.companion.speech import VOICE_TOOL_DEFINITIONS

    tool = VOICE_TOOL_DEFINITIONS[0]
    assert {"spoken_text", "delivery_style"} <= tool["parameters"]["properties"].keys()
    assert tool["parameters"]["required"] == ["spoken_text"]
    for prompt in (
        companion_hooks.REPLY_CHANNEL_INSTRUCTION,
        companion_hooks.LIVE_REPLY_CHANNEL_INSTRUCTION,
        str(tool),
    ):
        assert "嘿嘿" not in prompt and "俏皮撒娇" not in prompt
        assert "heavy crying" not in prompt and "\ufffd" not in prompt


def test_short_memory_check_uses_only_the_admitted_self_reply():
    def check(question, author="42", kind="protocol_accepted", quote="receipt"):
        turn = PreparedSource("current", "v", "12345", (), question, reply_to=(quote,))
        prior = PreparedSource(
            "receipt", "v", author, (), "之前的偏好", source_kind=kind
        )
        return memory_check_context(
            PreparedCompanionInput(OWNER, "current", (turn, prior)), "12345", "42"
        )

    topic, cue = check("真的记住了吗")
    assert topic == "之前的偏好" and "写入回执" in cue
    assert not check("真的记住了吗", author="54321")[0]
    assert not check("真的记住了吗", kind="platform_message")[0]
    assert not check("真的记住了吗", quote="missing")[0]
    assert check("好哦，亲亲猫猫") == ("", "")


@pytest.mark.asyncio
async def test_keepsakes_only_answer_owner_recollections_in_the_original_window(chat):
    ctx, event, _ = chat
    event.set_extra("_trace_persona_id", "cat")
    row = {"session": event.unified_msg_origin, "sender_id": "12345"}
    archive = {
        "praise_jar": [
            *(dict(row, quote=f"旧夸奖{i}", ts=i) for i in range(5)),
            dict(row, quote="他人的话", sender_id="54321", ts=8),
            dict(row, quote="其他窗口", session=TARGET, ts=9),
        ]
    }

    def recall(query, sender="12345"):
        prepared = PreparedCompanionInput(
            OWNER, "current", (PreparedSource("current", "v", sender, (), query),)
        )
        return _recalled_keepsakes(ctx, event, prepared, archive)

    for query in (
        "你说这样对不对",
        "吃饱了没呀",
        "好棒呀",
        "以前怎么没带口癖",
        "记得「另一句话」吗",
    ):
        assert not recall(query)
    assert [item["quote"] for item in recall("我以前怎么夸你的")["praise_jar"]] == [
        "旧夸奖4",
        "旧夸奖3",
    ]
    assert recall("还记得「旧夸奖1」吗")["praise_jar"] == [archive["praise_jar"][1]]
    assert not recall("我以前怎么夸你的", "54321")
    event.get_group_id.return_value = "77"
    assert not recall("我以前怎么夸你的")
    assert len(archive["praise_jar"]) == 7


@pytest.mark.asyncio
async def test_voice_observations_require_current_visible_authored_text(chat):
    ctx, event, db = chat
    await _exchange(db)
    await _exchange(db, peer="12345")
    await _exchange(db, peer="88888", persona="dog")
    query = "为什么只有和我说话才带咕呀"

    async def read(question=query, now=NOW):
        return await speech_evidence(ctx, event, OWNER, question, "咕", now=now)

    async with db.get_db() as s:
        for scope, extra in [
            (SCOPE.replace("54321", "12345"), {"persona_id": "cat"}),
            (SCOPE.replace("54321", "88888"), {}),
            (SCOPE, {"delivery_kind": "parser"}),
        ]:
            receipt = await s.get(SourceRevision, (scope, "r2", "v"))
            receipt.content = json.dumps(
                dict(json.loads(receipt.content), text="private 咕", **extra)
            )
        await s.commit()
    evidence = await read()
    assert "当前私聊出现过" in evidence and "其他私聊样本中未见" in evidence
    assert all(word not in evidence for word in ("54321", "private", "小星"))
    assert not await read("早呀咕")
    assert not await read("咕咕，今天怎么了")
    assert not await read(now=NOW + timedelta(days=1))
    assert not await speech_evidence(ctx, _event("54321"), PEER, query, "咕", now=NOW)
    async with db.get_db() as s:
        snapshot = await private_outbox(
            s, PEER, NOW.timestamp() - 86400, NOW.timestamp()
        )
        assert list(snapshot) == ["last_reply_at"]
        assert snapshot["last_reply_at"][:2] == (NOW.timestamp() - 118, 1)
        (await s.get(SourceHead, (SCOPE, "1"))).allowed = False
        await s.commit()
    assert "其他私聊" not in await read()
    async with db.get_db() as s:
        assert not await private_outbox(
            s, PEER, NOW.timestamp() - 86400, NOW.timestamp()
        )
    ctx.companion_configuration["memory"]["visibility"][
        "allow_self_timeline_everywhere"
    ] = False
    assert not await read()


@pytest.mark.asyncio
async def test_notice_followed_by_named_conversation_reaches_prompt_and_tool(
    chat, monkeypatch
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr("astrbot.core.companion.contact_history.datetime", Clock)
    ctx, e, db = chat
    await _exchange(db)
    await _exchange(db, peer="54322", notice=False, name="other")
    for query in (
        "今天找猫猫的新伙伴",
        "今天谁和你新加了好友",
        "今天 新加好友 朋友",
        "今天谁加你了",
        "54321",
        "私聊小星打个招呼",
        "认识星光吗",
        "今天和小星聊了什么",
        "去找小星说两句",
        "星光",
        "小星の星光",
    ):
        contacts = await contact_history(ctx, e, OWNER, query, now=NOW)
        assert len(contacts) == 1
        item = contacts[0]
        assert item["target_session"] == TARGET
        assert item["display_name"] == "小星の星光"
        assert (
            item["friend_notice_at"]
            == item["first_exchange_at"]
            < item["last_conversation_at"]
            < item["last_reply_at"]
        )
        assert "private" not in str(item)
    tool = CompanionMemoryTools(ctx)
    tool._prepared = AsyncMock(return_value=SimpleNamespace(domain=OWNER))
    ctx.companion.recall = AsyncMock(return_value=[])
    result = await tool.recall(e, "2026-12-13 小星の星光")
    assert result["verified_contacts"] == contacts
    assert result["memories"] == []


@pytest.mark.parametrize("blocks", [False, True])
def test_contact_tool_results_are_live_only_without_mutating_canonical_history(blocks):
    original = {
        "verified_contacts": [{"target_session": TARGET, "own_impressions": ["past"]}],
        "memories": ["retained"],
    }
    raw = json.dumps(original)
    call = Message(
        role="assistant",
        content="",
        tool_calls=[
            {
                "id": "m",
                "type": "function",
                "function": {"name": "memory_companion_recall", "arguments": "{}"},
            }
        ],
    )
    result = Message(
        role="tool", content=[TextPart(text=raw)] if blocks else raw, tool_call_id="m"
    )
    messages = [Message(role="user", content="hello"), call, result]
    assert _refresh_contact_history(messages) is messages
    messages += [
        Message(role="assistant", content="replied"),
        Message(role="user", content="next"),
    ]
    view = _refresh_contact_history(messages)
    assert view[1] is call and view[2] is not result
    clean = json.loads(view[2].content[0].text if blocks else view[2].content)
    assert clean["memories"] == ["retained"] and "verified_contacts" not in clean
    assert TARGET in str(messages[2].content) and TARGET not in str(view[2].content)


@pytest.mark.asyncio
async def test_contact_followup_uses_visible_turn_without_guessing_route(chat):
    ctx, e, db = chat
    await _exchange(db)
    await _exchange(db, peer="65432", name="另一位")
    history = [
        {"role": "user", "content": "54321"},
        {"role": "tool", "content": "65432"},
        {"role": "assistant", "content": "小星の星光，65432？"},
    ]
    for question in (
        "笨蛋，不是给你做了记忆互通嘛",
        "那就跟她打个招呼吧",
        "现在看看呢",
    ):
        rows = await contact_history(ctx, e, OWNER, question, contexts=history, now=NOW)
        assert [item["target_session"] for item in rows] == [TARGET]
    rows = await contact_history(ctx, e, OWNER, "联系65432", contexts=history, now=NOW)
    assert [item["target_session"] for item in rows] == ["default:FriendMessage:65432"]
    assert not await contact_history(
        ctx, e, OWNER, "她呢", contexts=history[1:2], now=NOW
    )


@pytest.mark.asyncio
async def test_date_persona_scope_and_live_heads(chat):
    ctx, e, db = chat
    await _exchange(db)
    await _exchange(db, peer="54322", persona="dog")
    for query in ("昨天的新伙伴", "54322", "54323", "你好"):
        assert not await contact_history(ctx, e, OWNER, query, now=NOW)
    assert not await contact_history(
        ctx, _event("54321"), PEER, "今天新加的好友", now=NOW
    )
    e.get_group_id.return_value = "321"
    assert not await contact_history(ctx, e, OWNER, "54321", now=NOW)
    e.get_group_id.return_value = ""
    ctx.companion_configuration["memory"]["scope_control"] = {
        "private_recall_enabled": False
    }
    assert not await contact_history(ctx, e, OWNER, "54321", now=NOW)
    ctx.companion_configuration["memory"]["scope_control"].clear()
    async with db.get_db() as s:
        (await s.get(SourceHead, (SCOPE, "r1"))).allowed = False
        (await s.get(SourceHead, (SCOPE, "2"))).conflicted = True
        await s.commit()
    assert not await contact_history(ctx, e, OWNER, "54321", now=NOW)


@pytest.mark.asyncio
async def test_ambiguous_names_keep_distinct_destinations(chat):
    ctx, e, db = chat
    await _exchange(db)
    await _exchange(db, peer="54322")
    rows = await contact_history(ctx, e, OWNER, "联系小星", now=NOW)
    assert {r["target_session"] for r in rows} == {
        TARGET,
        "default:FriendMessage:54322",
    }


@pytest.mark.asyncio
async def test_topic_search_reads_personal_impressions_with_live_lineage(chat):
    ctx, e, db = chat
    await _exchange(db)
    async with db.get_db() as s:
        thought = await s.get(CompanionRevision, (PEER, "reflection", "2", 1))
        thought.payload = json.dumps(
            {"scope": SCOPE, "mode": "current", "text": "一起聊到星空，很开心"}
        )
        await s.commit()
    found = await contact_history(ctx, e, OWNER, "星空", now=NOW, for_tool=True)
    assert found[0]["own_impressions"][0]["impression"] == "一起聊到星空，很开心"
    assert "private" not in str(found)
    assert not await contact_history(ctx, e, OWNER, "无关内容", now=NOW, for_tool=True)
    async with db.get_db() as s:
        (await s.get(SourceHead, (SCOPE, "2"))).revision = "replacement"
        await s.commit()
    assert not await contact_history(ctx, e, OWNER, "星空", now=NOW, for_tool=True)


@pytest.mark.asyncio
async def test_shared_voice_is_one_explicit_syllable_and_obeys_source_revocation(
    chat, monkeypatch
):
    ctx, _, db = chat
    async with db.get_db() as s:
        source = OWNER.replace('"cat",', "")
        s.add(SourceHead(scope=source, source_id="v", revision="1"))
        s.add(
            SourceRevision(
                scope=source,
                source_id="v",
                revision="1",
                content=json.dumps(
                    {
                        "sender_id": "12345",
                        "source_kind": "platform_message",
                        "text": "群聊也保留咕的口癖",
                    }
                ),
            )
        )
        attrs = {
            "domain": OWNER,
            "kind": "core_memory",
            "entry_id": "voice",
            "revision": 1,
        }
        s.add(CompanionHead(**attrs))
        pref = {
            "target_id": "12345",
            "kind": "preference",
            "enabled": True,
            "interpretation": "explicit_user_requested_block",
            "content": "平时“咕”的口癖在群聊里也保持一致。private note",
        }
        s.add(
            CompanionRevision(
                **attrs,
                created_at=NOW.timestamp(),
                source_refs='[{"message_id":"v","revision":"1"}]',
                payload=json.dumps(pref),
            )
        )
        await s.commit()
    e = _event("54321")
    assert await conversation_continuity(ctx, e, PEER, now=NOW) == ([], False)
    owner = _event("12345")
    assert await conversation_continuity(ctx, owner, OWNER, now=NOW) == ([], "咕")
    auth = ctx.companion
    auth.recall = AsyncMock(return_value=[])
    auth.affect = AsyncMock(return_value={})
    auth.read_recent_diaries = AsyncMock(return_value=[])
    auth.read_reflections = AsyncMock(return_value={"reflections": []})
    auth.interruptions = AsyncMock(return_value=[])
    auth.core = SimpleNamespace(blocks=AsyncMock(return_value=[]))
    auth.dossier = SimpleNamespace(injected_view=AsyncMock(return_value=None))
    monkeypatch.setattr(
        companion_hooks.HostSpeech, "configured_for", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        companion_hooks, "load_chat_life_inputs", AsyncMock(return_value=(None, None))
    )
    ctx.sources = SourceManager(db)
    hooks = companion_hooks.CompanionHooks(ctx)
    await _exchange(db)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr("astrbot.core.companion.contact_history.datetime", Clock)
    for mode in ("new_friend", "friend", "scheduled", "group", "owner"):
        event = _event("12345" if mode == "owner" else "54321")
        domain = OWNER if mode == "owner" else PEER
        grant = None
        if mode == "scheduled":
            grant = IntentionGrant(
                PEER, "wake", 1, "token", (), NOW.timestamp(), "hello"
            )
            event.set_extra("companion_technical_wake", grant)
        if mode == "group":
            domain = PEER.replace("FriendMessage", "GroupMessage")
            event.get_group_id.return_value = "54321"
            event.get_message_type.return_value = MessageType.GROUP_MESSAGE
            event.unified_msg_origin = TARGET.replace("FriendMessage", "GroupMessage")
            monkeypatch.setattr(companion_hooks, "direct_admission", lambda _: None)
        message = {
            "new_friend": FRIEND_NOTICE_TEXT,
            "scheduled": "",
            "group": "hello",
        }.get(mode, "为什么只有和我说话的时候带咕")
        event.get_message_str.return_value = message
        event.get_messages.return_value = []
        event.set_extra("_trace_persona_id", "cat")
        turn = PreparedSource("in", "1", event.get_sender_id(), (), message)
        prepared = PreparedCompanionInput(domain, "in", (turn,), grant)
        event.set_extra("_companion_prepared", prepared)
        auth.prepare = auth.prepare_wake = AsyncMock(return_value=prepared)
        request = ProviderRequest(
            conversation=SimpleNamespace(history=[]), system_prompt="cat persona"
        )
        await hooks._prepare(event, request, asyncio.Event(), ())
        assert request.system_prompt.count("cat persona") == 1
        assert "不必用夸人" not in request.system_prompt
        assert "有分歧" not in request.system_prompt
        assert "「咕」" not in request.system_prompt
        assert "语气词「咕」" not in str(request.extra_user_content_parts)
        assert ("「咕」" in str(request.extra_user_content_parts)) == (mode == "owner")
        assert "private note" not in request.system_prompt
        assert "private note" not in str(request.extra_user_content_parts)
        assert ("可能自动发出" in str(request.extra_user_content_parts)) == (
            mode == "new_friend"
        )
        assert "[Private conversation]" not in request.system_prompt
        assert ("其他私聊样本中未见" in str(request.extra_user_content_parts)) == (
            mode == "owner"
        )
        assert "private reply" not in str(request.extra_user_content_parts)
    async with db.get_db() as s:
        (await s.get(SourceHead, (source, "v"))).allowed = False
        await s.commit()
    assert await conversation_continuity(ctx, owner, OWNER, now=NOW) == ([], False)
    assert await conversation_continuity(ctx, e, PEER, now=NOW) == ([], False)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [OWNER, PEER])
async def test_proactive_wake_requires_actual_ack_and_live_intention(chat, target):
    ctx, e, db = chat
    scope = target.replace('"cat",', "")
    peer = json.loads(target)[-1]
    ref = {"message_id": "configured:example", "revision": "trigger"}
    trigger = {
        "source_kind": "configured_intention",
        "sender_id": "42",
        "planned_target_id": peer,
        "occurred_at": NOW.timestamp() - 12,
        "configuration": {"namespace": "proactive.thinking"},
    }
    planned = {"domain": target, "kind": "intention", "entry_id": "plan", "revision": 1}
    async with db.get_db() as s:
        key = {
            "scope": scope,
            "source_id": ref["message_id"],
            "revision": ref["revision"],
        }
        s.add(SourceHead(**key))
        s.add(SourceRevision(**key, content=json.dumps(trigger)))
        s.add(CompanionHead(**planned))
        s.add(
            CompanionRevision(
                **planned,
                created_at=NOW.timestamp() - 10,
                source_refs=json.dumps([ref]),
                payload='{"state":"completed"}',
            )
        )
        await s.commit()
    question = "今天你主动找过谁"
    assert not await contact_history(ctx, e, OWNER, question, now=NOW)
    async with db.get_db() as s:
        key = {"scope": scope, "source_id": "accepted", "revision": "sent"}
        receipt = {
            "source_kind": "protocol_accepted",
            "sender_id": "42",
            "text": "sent greeting",
            "occurred_at": NOW.timestamp() - 5,
            "origin_sources": [ref],
        }
        s.add(SourceHead(**key))
        s.add(SourceRevision(**key, content=json.dumps(receipt)))
        await s.commit()
    found = await contact_history(ctx, e, OWNER, question, now=NOW)
    assert (
        len(found) == 1
        and "last_initiated_at" in found[0]
        and "last_reply_at" not in found[0]
    )
    if target == OWNER:
        assert found[0]["current_chat"] is True
        assert (
            await contact_history(ctx, e, OWNER, "今天你主动找过我吗", now=NOW) == found
        )
    else:
        assert found[0]["target_session"] == TARGET
        assert not await contact_history(ctx, e, OWNER, "今天你主动找过我吗", now=NOW)
    assert "sent greeting" not in str(found)
    sent, _ = await conversation_continuity(ctx, _event(peer), target, now=NOW)
    assert [item["text"] for item in sent] == ["sent greeting"]
    async with db.get_db() as s:
        (await s.get(SourceHead, (scope, "configured:example"))).conflicted = True
        await s.commit()
    assert not await contact_history(ctx, e, OWNER, question, now=NOW)
    assert await conversation_continuity(ctx, _event(peer), target, now=NOW) == (
        [],
        False,
    )


@pytest.mark.asyncio
async def test_group_contact_and_receipt_cannot_bleed_into_same_number_dm(chat):
    ctx, e, db = chat
    target = PEER.replace("FriendMessage", "GroupMessage")
    scope = SCOPE.replace("FriendMessage", "GroupMessage")
    async with SourceManager(db).bind(e):
        e.get_extra("_source_delivery_callback")(
            {"message_id": 445},
            [{"type": "text", "data": {"text": "hello group"}}],
            target_window=("GroupMessage", "54321"),
        )
    now = datetime.now(UTC)
    assert not await contact_history(ctx, e, OWNER, "54321", now=now)
    group = await contact_history(ctx, e, OWNER, "群54321", now=now)
    assert group[0]["target_session"] == "default:GroupMessage:54321"
    assert await conversation_continuity(ctx, _event("54321"), PEER, now=now) == (
        [],
        False,
    )
    g = _event("33333")
    g.get_group_id.return_value = "54321"
    g.get_message_type.return_value = MessageType.GROUP_MESSAGE
    g.set_extra("_companion_prepared", PreparedCompanionInput(target, "msg", ()))
    sent, _ = await conversation_continuity(ctx, g, target, now=now)
    assert sent[0]["text"] == "hello group"
    async with db.get_db() as s:
        assert await s.get(SourceHead, (scope, "445"))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["accepted", "denied", "timeout", "missing_id"])
async def test_cross_chat_protocol_receipt_has_only_destination_lineage(
    chat, monkeypatch, mode
):
    ctx, event, db = chat
    adapter = object.__new__(AiocqhttpAdapter)
    adapter.meta = lambda: SimpleNamespace(id="default", name="aiocqhttp")
    adapter.bot = event.bot = SimpleNamespace(
        send_private_msg=AsyncMock(
            return_value={"message_id": 901} if mode != "missing_id" else {}
        )
    )
    if mode == "denied":
        event.role = "member"
    if mode == "timeout":
        adapter.bot.send_private_msg.side_effect = TimeoutError
    ctx.platform_manager = SimpleNamespace(platform_insts=[adapter])
    ctx.send_message = lambda session, chain: Context.send_message(ctx, session, chain)
    monkeypatch.setattr(Platform, "send_by_session", AsyncMock())
    agent = SimpleNamespace(context=SimpleNamespace(event=event, context=ctx))
    token = current_message_event.set(event)
    try:
        async with SourceManager(db).bind(event):
            result = await SendMessageToUserTool().call(
                agent,
                session=TARGET,
                messages=[{"type": "plain", "text": "hello from me"}],
            )
            if mode in ("accepted", "timeout"):
                assert (
                    await SendMessageToUserTool().call(
                        agent,
                        session=TARGET,
                        messages=[{"type": "plain", "text": "hello from me"}],
                    )
                    == result
                )
                adapter.bot.send_private_msg.assert_awaited_once()
            assert not event.get_extra("source_deliveries")
    finally:
        current_message_event.reset(token)
    async with db.get_db() as s:
        rows = (await s.scalars(select(SourceRevision))).all()
    if mode != "accepted":
        assert not rows
        if mode == "denied":
            adapter.bot.send_private_msg.assert_not_awaited()
        if mode == "timeout":
            assert "unknown" in result
            adapter.bot.send_private_msg.assert_awaited_once()
        return
    assert "Message sent" in result
    assert adapter.bot.send_private_msg.await_args.kwargs["user_id"] == 54321
    assert len(rows) == 1 and rows[0].scope == SCOPE and rows[0].source_id == "901"
    payload = json.loads(rows[0].content)
    assert "origin_source" not in payload and "12345" not in str(payload)
    assert payload["recipient_delivery_confirmed"] is False
    now = datetime.fromtimestamp(payload["occurred_at"], UTC) + timedelta(seconds=1)
    peer = _event("54321")
    sent, _ = await conversation_continuity(ctx, peer, PEER, now=now)
    assert [x["text"] for x in sent] == ["hello from me"]
    assert await conversation_continuity(ctx, event, OWNER, now=now) == ([], False)
    assert await conversation_continuity(
        ctx, peer, PEER, now=now + timedelta(days=2)
    ) == ([], False)
    contacts = await contact_history(ctx, event, OWNER, "54321", now=now)
    assert "last_initiated_at" in contacts[0] and "last_reply_at" not in contacts[0]
    async with db.get_db() as s:
        (await s.get(SourceHead, (SCOPE, "901"))).allowed = False
        await s.commit()
    assert await conversation_continuity(ctx, peer, PEER, now=now) == ([], False)


@pytest.mark.asyncio
async def test_owner_can_recall_only_verified_group_words_and_loses_revoked_sources(
    chat,
):
    import hashlib

    ctx, e, db = chat
    ctx.sources = SourceManager(db)
    visibility = ctx.companion_configuration["memory"]["visibility"]
    visibility["owner_continuity_groups"] = ["54321"]
    visibility["allow_group_public_in_private"] = False
    scope = SCOPE.replace("FriendMessage", "GroupMessage")
    async with db.get_db() as session:

        def add(key, **fields):
            payload = json.dumps(dict(assets=[], message_id=key, **fields))
            rev = hashlib.sha256(payload.encode()).hexdigest()
            attrs = {"scope": scope, "source_id": key, "revision": rev}
            session.add(SourceHead(**attrs))
            session.add(SourceRevision(**attrs, content=payload))
            return {"message_id": key, "revision": rev}

        ref, dep = [
            add(
                key,
                sender_id="54322",
                source_kind="platform_message",
                occurred_at=NOW.timestamp() - 120,
                text="not mine",
            )
            for key in ("q", "dep")
        ]
        for i, (persona, words) in enumerate(
            [
                ("cat", "my first reply"),
                ("cat", "my second reply"),
                ("other", "not this persona"),
            ]
        ):
            add(
                str(i),
                sender_id="42",
                source_kind="protocol_accepted",
                occurred_at=NOW.timestamp() - 30,
                text=words,
                persona_id=persona,
                origin_source=ref,
                origin_sources=[ref, dep],
            )
        await session.commit()

    async def read(question, **kwargs):
        return json.dumps(
            await contact_history(ctx, e, OWNER, question, now=NOW, **kwargs)
        )

    for question in ("你在群里的表现有点奇怪", "小伙伴的群（54321）"):
        result = await read(question)
        assert "my first reply" in result and "my second reply" in result
        assert "not mine" not in result and "not this persona" not in result
    assert "my first reply" in await read("54321", for_tool=True)
    assert "my first reply" not in await read("群 88888")
    assert "my first reply" not in await read("昨天在群里说过什么")
    assert "my first reply" not in await read("晚安")
    visibility["owner_continuity_groups"] = []
    assert "my first reply" not in await read("群54321")
    visibility["owner_continuity_groups"] = ["54321"]
    async with db.get_db() as session:
        block = await session.get(SourceHead, (scope, "dep"))
        block.allowed = False
        await session.commit()
    assert "my first reply" not in await read("群54321")
